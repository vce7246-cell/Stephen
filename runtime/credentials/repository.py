"""Credential metadata only; no OAuth material or secret-store records."""

import json
import sqlite3
from datetime import datetime, timezone

from runtime.credentials.contracts import AuthorizationAttemptV1, CredentialMetadataV1
from runtime.database.repositories import transaction


STATUSES = frozenset({"active", "reauth_required", "revoking", "revocation_pending",
                      "revoked", "disabled"})
TRANSITIONS = {
    "active": frozenset({"reauth_required", "revoking", "disabled"}),
    "reauth_required": frozenset({"revoking", "disabled"}),
    "disabled": frozenset({"revoking"}),
    "revoking": frozenset({"revocation_pending", "revoked"}),
    "revocation_pending": frozenset({"revoked"}),
    "revoked": frozenset(),
}


def _stamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("UTC-aware credential timestamp required")
    return value.astimezone(timezone.utc).isoformat()


def _metadata(row: sqlite3.Row) -> CredentialMetadataV1:
    scopes = json.loads(row["granted_scopes_json"])
    if not isinstance(scopes, list) or any(not isinstance(scope, str) for scope in scopes):
        raise ValueError("invalid persisted scopes")
    return CredentialMetadataV1(
        credential_ref=row["credential_ref"], provider=row["provider"],
        local_user_ref=row["local_user_ref"], account_ref=row["account_ref"],
        client_binding_ref=row["client_binding_ref"],
        provider_binding_ref=row["provider_binding_ref"],
        granted_scopes=tuple(scopes), status=row["status"],
        access_expires_at=datetime.fromisoformat(row["access_expires_at"])
        if row["access_expires_at"] else None,
        refresh_expires_at=datetime.fromisoformat(row["refresh_expires_at"])
        if row["refresh_expires_at"] else None,
        binding_revision=row["binding_revision"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
        last_validated_at=datetime.fromisoformat(row["last_validated_at"])
        if row["last_validated_at"] else None,
        revoked_at=datetime.fromisoformat(row["revoked_at"]) if row["revoked_at"] else None,
    )


class CredentialMetadataRepository:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def create(self, metadata: CredentialMetadataV1) -> None:
        if not isinstance(metadata, CredentialMetadataV1):
            raise TypeError("CredentialMetadataV1 required")
        identity = (metadata.credential_ref, metadata.provider, metadata.local_user_ref,
                    metadata.account_ref, metadata.client_binding_ref,
                    metadata.provider_binding_ref)
        if (any(not isinstance(value, str) or not value.strip() for value in identity)
                or metadata.status not in STATUSES or metadata.binding_revision < 1
                or not metadata.granted_scopes
                or any(not isinstance(scope, str) or not scope.strip()
                       for scope in metadata.granted_scopes)
                or len(set(metadata.granted_scopes)) != len(metadata.granted_scopes)
                or metadata.status == "active" and metadata.access_expires_at is None):
            raise ValueError("invalid credential metadata")
        stamps = tuple(_stamp(value) for value in (
            metadata.access_expires_at, metadata.refresh_expires_at, metadata.created_at,
            metadata.updated_at, metadata.last_validated_at, metadata.revoked_at))
        with transaction(self.db):
            self.db.execute(
                """INSERT INTO credential_metadata
                (credential_ref,provider,local_user_ref,account_ref,client_binding_ref,
                 provider_binding_ref,granted_scopes_json,status,access_expires_at,
                 refresh_expires_at,binding_revision,created_at,updated_at,last_validated_at,revoked_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (*identity, json.dumps(sorted(metadata.granted_scopes), separators=(",", ":")),
                 metadata.status, stamps[0], stamps[1], metadata.binding_revision,
                 *stamps[2:]),
            )

    def read(self, credential_ref: str) -> CredentialMetadataV1 | None:
        row = self.db.execute("SELECT * FROM credential_metadata WHERE credential_ref=?",
                              (credential_ref,)).fetchone()
        return _metadata(row) if row is not None else None

    def create_attempt(self, attempt: AuthorizationAttemptV1) -> None:
        if (not isinstance(attempt, AuthorizationAttemptV1) or attempt.status != "pending"
                or attempt.completed_at is not None or attempt.bound_credential_ref is not None
                or any(not isinstance(value, str) or not value.strip() for value in
                       (attempt.attempt_ref, attempt.provider, attempt.local_user_ref,
                        attempt.client_binding_ref))
                or not attempt.requested_scopes
                or any(not isinstance(scope, str) or not scope.strip()
                       for scope in attempt.requested_scopes)
                or len(set(attempt.requested_scopes)) != len(attempt.requested_scopes)
                or attempt.expires_at <= attempt.created_at):
            raise ValueError("invalid pending authorization attempt")
        with transaction(self.db):
            self.db.execute(
                """INSERT INTO credential_authorization_attempts
                (attempt_ref,provider,local_user_ref,client_binding_ref,requested_scopes_json,
                 status,created_at,expires_at)
                VALUES (?,?,?,?,?,'pending',?,?)""",
                (attempt.attempt_ref, attempt.provider, attempt.local_user_ref,
                 attempt.client_binding_ref,
                 json.dumps(sorted(attempt.requested_scopes), separators=(",", ":")),
                 _stamp(attempt.created_at), _stamp(attempt.expires_at)),
            )

    def read_attempt(self, attempt_ref: str) -> AuthorizationAttemptV1 | None:
        row = self.db.execute("SELECT * FROM credential_authorization_attempts WHERE attempt_ref=?",
                              (attempt_ref,)).fetchone()
        if row is None:
            return None
        return AuthorizationAttemptV1(
            attempt_ref=row["attempt_ref"], provider=row["provider"],
            local_user_ref=row["local_user_ref"], client_binding_ref=row["client_binding_ref"],
            requested_scopes=tuple(json.loads(row["requested_scopes_json"])),
            status=row["status"], created_at=datetime.fromisoformat(row["created_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            completed_at=datetime.fromisoformat(row["completed_at"])
            if row["completed_at"] else None,
            bound_credential_ref=row["bound_credential_ref"],
        )

    def claim_attempt(self, attempt_ref: str, at: datetime) -> str:
        stamp = _stamp(at)
        with transaction(self.db):
            row = self.db.execute(
                "SELECT status,expires_at FROM credential_authorization_attempts WHERE attempt_ref=?",
                (attempt_ref,),
            ).fetchone()
            if row is None:
                return "unknown_attempt"
            if row["status"] != "pending":
                return "attempt_replayed"
            if at >= datetime.fromisoformat(row["expires_at"]):
                self.db.execute(
                    """UPDATE credential_authorization_attempts
                       SET status='expired',completed_at=? WHERE attempt_ref=? AND status='pending'""",
                    (stamp, attempt_ref),
                )
                return "attempt_expired"
            cursor = self.db.execute(
                """UPDATE credential_authorization_attempts
                   SET status='consumed',completed_at=? WHERE attempt_ref=? AND status='pending'""",
                (stamp, attempt_ref),
            )
            return "claimed" if cursor.rowcount == 1 else "attempt_replayed"

    def fail_attempt(self, attempt_ref: str, at: datetime) -> None:
        with transaction(self.db):
            self.db.execute(
                """UPDATE credential_authorization_attempts SET status='failed',completed_at=?
                   WHERE attempt_ref=? AND status='consumed' AND bound_credential_ref IS NULL""",
                (_stamp(at), attempt_ref),
            )

    def _activate_verified(self, attempt_ref: str, credential_ref: str,
                           expected_revision: int, at: datetime) -> bool:
        """Broker-only transaction; general status updates cannot activate."""
        stamp = _stamp(at)
        with transaction(self.db):
            attempt = self.read_attempt(attempt_ref)
            metadata = self.read(credential_ref)
            if (attempt is None or metadata is None or attempt.status != "consumed"
                    or attempt.bound_credential_ref is not None or at >= attempt.expires_at
                    or metadata.status != "disabled"
                    or metadata.binding_revision != expected_revision
                    or metadata.access_expires_at is None or at >= metadata.access_expires_at
                    or (attempt.provider, attempt.local_user_ref, attempt.client_binding_ref)
                    != (metadata.provider, metadata.local_user_ref, metadata.client_binding_ref)
                    or set(attempt.requested_scopes) != set(metadata.granted_scopes)):
                return False
            cursor = self.db.execute(
                """UPDATE credential_metadata SET status='active',
                   binding_revision=binding_revision+1,updated_at=?
                   WHERE credential_ref=? AND status='disabled' AND binding_revision=?""",
                (stamp, credential_ref, expected_revision),
            )
            if cursor.rowcount != 1:
                return False
            cursor = self.db.execute(
                """UPDATE credential_authorization_attempts SET bound_credential_ref=?
                   WHERE attempt_ref=? AND status='consumed' AND bound_credential_ref IS NULL""",
                (credential_ref, attempt_ref),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("attempt activation conflict")
            return True

    def update_status(self, credential_ref: str, expected_revision: int,
                      status: str, at: datetime) -> bool:
        stamp = _stamp(at)
        if status not in STATUSES or not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValueError("invalid credential transition")
        with transaction(self.db):
            row = self.db.execute(
                "SELECT status FROM credential_metadata WHERE credential_ref=? AND binding_revision=?",
                (credential_ref, expected_revision),
            ).fetchone()
            if row is None or status not in TRANSITIONS[row["status"]]:
                return False
            cursor = self.db.execute(
                """UPDATE credential_metadata SET status=?,binding_revision=binding_revision+1,
                   updated_at=?,revoked_at=CASE WHEN ?='revoked' THEN ? ELSE revoked_at END
                   WHERE credential_ref=? AND binding_revision=? AND status=?""",
                (status, stamp, status, stamp, credential_ref, expected_revision, row["status"]),
            )
            return cursor.rowcount == 1

    def cas_revision_update(self, credential_ref: str, expected_revision: int,
                            access_expires_at: datetime, at: datetime) -> bool:
        expiry, stamp = _stamp(access_expires_at), _stamp(at)
        if (not isinstance(expected_revision, int) or expected_revision < 1
                or access_expires_at <= at):
            raise ValueError("future expiry and positive revision required")
        with transaction(self.db):
            cursor = self.db.execute(
                """UPDATE credential_metadata SET binding_revision=binding_revision+1,
                   access_expires_at=?,updated_at=?
                   WHERE credential_ref=? AND binding_revision=? AND status='active'""",
                (expiry, stamp, credential_ref, expected_revision),
            )
            return cursor.rowcount == 1
