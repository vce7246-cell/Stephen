"""In-memory Broker with opaque mock records, never OAuth tokens."""

import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Callable

from runtime.credentials.contracts import (
    CredentialMetadataV1, CredentialRejected, CredentialUseV1,
    CredentialValidationV1, RevocationReceiptV1, ScopedLeaseV1,
)
from runtime.credentials.secret_store import MockSecretStore, SecretPresenceStore


class MockCredentialBroker:
    def __init__(self, grant_is_active: Callable[[str, str, str, str], bool],
                 clock: Callable[[], datetime] | None = None,
                 secret_store: SecretPresenceStore | None = None,
                 lease_duration: timedelta = timedelta(minutes=5)) -> None:
        if not callable(grant_is_active):
            raise TypeError("a current Grant check is required")
        self._grant_is_active = grant_is_active
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if lease_duration <= timedelta(0):
            raise ValueError("positive lease duration required")
        self._lease_duration = lease_duration
        self.__secrets = secret_store if secret_store is not None else MockSecretStore()
        self._metadata: dict[str, CredentialMetadataV1] = {}
        self._leases: dict[str, ScopedLeaseV1] = {}

    def now(self) -> datetime:
        return self._clock()

    def bind_mock(self, *, provider: str, local_user_ref: str, account_ref: str,
                  client_binding_ref: str, provider_binding_ref: str,
                  granted_scopes: tuple[str, ...], access_expires_at: datetime) -> CredentialMetadataV1:
        if (not all((provider, local_user_ref, account_ref, client_binding_ref,
                     provider_binding_ref)) or not granted_scopes
                or len(set(granted_scopes)) != len(granted_scopes)
                or access_expires_at.tzinfo is None or access_expires_at <= self._clock()):
            raise ValueError("valid mock binding metadata and future expiry required")
        now = self._clock()
        metadata = CredentialMetadataV1(
            credential_ref=secrets.token_urlsafe(24), provider=provider,
            local_user_ref=local_user_ref, account_ref=account_ref,
            client_binding_ref=client_binding_ref, provider_binding_ref=provider_binding_ref,
            granted_scopes=tuple(granted_scopes), status="active",
            access_expires_at=access_expires_at, refresh_expires_at=None,
            binding_revision=1, created_at=now, updated_at=now,
        )
        self._metadata[metadata.credential_ref] = metadata
        self.__secrets.add(metadata.credential_ref)
        return metadata

    def describe(self, credential_ref: str) -> CredentialMetadataV1 | None:
        return self._metadata.get(credential_ref)

    def _secret_present(self, credential_ref: str) -> bool:
        return self.__secrets.contains(credential_ref)

    def validate(self, use: CredentialUseV1) -> CredentialValidationV1:
        if not isinstance(use, CredentialUseV1):
            raise TypeError("CredentialUseV1 required")
        metadata = self.describe(use.credential_ref)
        if metadata is None:
            return CredentialValidationV1(False, "unknown", None, None, "unknown_credential")
        reason = None
        now = self._clock()
        if metadata.status != "active":
            reason = "credential_inactive"
        elif (metadata.provider != use.provider or metadata.local_user_ref != use.local_user_ref
              or metadata.account_ref != use.account_ref
              or metadata.client_binding_ref != use.client_binding_ref
              or metadata.provider_binding_ref != use.provider_binding_ref):
            reason = "binding_mismatch"
        elif not set(use.required_scopes) <= set(metadata.granted_scopes):
            reason = "insufficient_scope"
        elif metadata.access_expires_at is None or now >= metadata.access_expires_at or now >= use.deadline_at:
            reason = "credential_expired"
        elif not self._secret_present(use.credential_ref):
            reason = "credential_unavailable"
        else:
            try:
                active = self._grant_is_active(use.grant_ref, use.local_user_ref,
                                               use.account_ref, use.resource_ref)
            except Exception:
                active = False
            if not active:
                reason = "grant_denied"
        return CredentialValidationV1(
            valid=reason is None, status=metadata.status,
            binding_revision=metadata.binding_revision,
            access_expires_at=metadata.access_expires_at, reason_code=reason,
        )

    def acquire(self, use: CredentialUseV1) -> ScopedLeaseV1:
        validation = self.validate(use)
        if not validation.valid:
            raise CredentialRejected(validation.reason_code or "credential_unavailable")
        now = self._clock()
        lease = ScopedLeaseV1(
            lease_ref=secrets.token_urlsafe(24), credential_ref=use.credential_ref,
            provider=use.provider, local_user_ref=use.local_user_ref,
            account_ref=use.account_ref, client_binding_ref=use.client_binding_ref,
            binding_revision=validation.binding_revision,
            allowed_binding_ref=use.provider_binding_ref,
            required_scopes=use.required_scopes, resource_ref=use.resource_ref,
            grant_ref=use.grant_ref, tool_call_id=use.tool_call_id,
            expires_at=min(now + self._lease_duration, validation.access_expires_at,
                           use.deadline_at),
        )
        self._leases[lease.lease_ref] = lease
        return lease

    def validate_lease(self, lease: ScopedLeaseV1, use: CredentialUseV1) -> CredentialValidationV1:
        validation = self.validate(use)
        if not validation.valid:
            return validation
        if (self._leases.get(lease.lease_ref) != lease
                or lease.credential_ref != use.credential_ref
                or lease.provider != use.provider or lease.local_user_ref != use.local_user_ref
                or lease.account_ref != use.account_ref
                or lease.client_binding_ref != use.client_binding_ref
                or lease.allowed_binding_ref != use.provider_binding_ref
                or lease.required_scopes != use.required_scopes
                or lease.resource_ref != use.resource_ref or lease.grant_ref != use.grant_ref
                or lease.tool_call_id != use.tool_call_id
                or lease.binding_revision != validation.binding_revision):
            return replace(validation, valid=False, reason_code="binding_revision_mismatch")
        if self._clock() >= lease.expires_at:
            return replace(validation, valid=False, reason_code="lease_expired")
        return validation

    def revoke(self, credential_ref: str, authenticated_user_ref: str,
               reason: str) -> RevocationReceiptV1:
        metadata = self._metadata.get(credential_ref)
        if metadata is None or metadata.local_user_ref != authenticated_user_ref or not reason:
            raise CredentialRejected("revoke_denied")
        now = self._clock()
        if metadata.status != "revoked":
            self._metadata[credential_ref] = replace(
                metadata, status="revoked", binding_revision=metadata.binding_revision + 1,
                updated_at=now, revoked_at=now,
            )
            self.__secrets.remove(credential_ref)
            self._leases = {ref: lease for ref, lease in self._leases.items()
                            if lease.credential_ref != credential_ref}
        return RevocationReceiptV1(True, "unknown", now)

    def rotate_mock_binding(self, credential_ref: str, authenticated_user_ref: str) -> None:
        metadata = self._metadata.get(credential_ref)
        if metadata is None or metadata.local_user_ref != authenticated_user_ref:
            raise CredentialRejected("binding_mismatch")
        self._metadata[credential_ref] = replace(
            metadata, binding_revision=metadata.binding_revision + 1,
            updated_at=self._clock(),
        )
