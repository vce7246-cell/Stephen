CREATE TABLE credential_metadata (
    credential_ref TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    local_user_ref TEXT NOT NULL,
    account_ref TEXT NOT NULL,
    client_binding_ref TEXT NOT NULL,
    provider_binding_ref TEXT NOT NULL,
    granted_scopes_json TEXT NOT NULL
        CHECK (json_valid(granted_scopes_json) AND json_type(granted_scopes_json) = 'array'),
    status TEXT NOT NULL CHECK (status IN
        ('active','reauth_required','revoking','revocation_pending','revoked','disabled')),
    access_expires_at TEXT,
    refresh_expires_at TEXT,
    binding_revision INTEGER NOT NULL CHECK (binding_revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_validated_at TEXT,
    revoked_at TEXT,
    CHECK (status != 'active' OR access_expires_at IS NOT NULL)
);

CREATE INDEX credential_owner_idx
    ON credential_metadata(local_user_ref, provider, account_ref);

CREATE TABLE credential_authorization_attempts (
    attempt_ref TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    local_user_ref TEXT NOT NULL,
    client_binding_ref TEXT NOT NULL,
    requested_scopes_json TEXT NOT NULL
        CHECK (json_valid(requested_scopes_json) AND json_type(requested_scopes_json) = 'array'),
    status TEXT NOT NULL CHECK (status IN ('pending','consumed','failed','expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    completed_at TEXT,
    bound_credential_ref TEXT REFERENCES credential_metadata(credential_ref)
);

CREATE INDEX credential_attempt_expiry_idx
    ON credential_authorization_attempts(status, expires_at);
