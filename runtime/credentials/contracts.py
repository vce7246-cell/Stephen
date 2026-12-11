"""Metadata-only contracts: none of these objects contain secret material."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class CredentialRejected(ValueError):
    def __init__(self, code: str, *, read_occurred: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.read_occurred = read_occurred


@dataclass(frozen=True)
class CredentialMetadataV1:
    credential_ref: str
    provider: str
    local_user_ref: str
    account_ref: str
    client_binding_ref: str
    provider_binding_ref: str
    granted_scopes: tuple[str, ...]
    status: str
    access_expires_at: datetime | None
    refresh_expires_at: datetime | None
    binding_revision: int
    created_at: datetime
    updated_at: datetime
    last_validated_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class AuthorizationAttemptV1:
    attempt_ref: str
    provider: str
    local_user_ref: str
    client_binding_ref: str
    requested_scopes: tuple[str, ...]
    status: str
    created_at: datetime
    expires_at: datetime
    completed_at: datetime | None = None
    bound_credential_ref: str | None = None


@dataclass(frozen=True)
class CredentialUseV1:
    credential_ref: str
    local_user_ref: str
    account_ref: str
    provider: str
    client_binding_ref: str
    provider_binding_ref: str
    required_scopes: tuple[str, ...]
    resource_ref: str
    tool_call_id: str
    grant_ref: str
    deadline_at: datetime

    def __post_init__(self) -> None:
        values = (self.credential_ref, self.local_user_ref, self.account_ref, self.provider,
                  self.client_binding_ref, self.provider_binding_ref, self.resource_ref,
                  self.tool_call_id, self.grant_ref)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("credential use requires bound references")
        if (not self.required_scopes or len(set(self.required_scopes)) != len(self.required_scopes)
                or any(not isinstance(scope, str) or not scope for scope in self.required_scopes)):
            raise ValueError("required scopes must be explicit")
        if self.deadline_at.tzinfo is None or self.deadline_at.utcoffset() is None:
            raise ValueError("credential deadline must be timezone-aware")


@dataclass(frozen=True)
class CredentialValidationV1:
    valid: bool
    status: str
    binding_revision: int | None
    access_expires_at: datetime | None
    reason_code: str | None = None


@dataclass(frozen=True)
class ScopedLeaseV1:
    lease_ref: str
    credential_ref: str
    provider: str
    local_user_ref: str
    account_ref: str
    client_binding_ref: str
    binding_revision: int
    allowed_binding_ref: str
    required_scopes: tuple[str, ...]
    resource_ref: str
    grant_ref: str
    tool_call_id: str
    expires_at: datetime


@dataclass(frozen=True)
class RevocationReceiptV1:
    local_disabled: bool
    remote_status: str
    observed_at: datetime


class CredentialBroker(Protocol):
    def validate(self, use: CredentialUseV1) -> CredentialValidationV1: ...

    def acquire(self, use: CredentialUseV1) -> ScopedLeaseV1: ...

    def revoke(self, credential_ref: str, authenticated_user_ref: str,
               reason: str) -> RevocationReceiptV1: ...
