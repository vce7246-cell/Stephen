CREATE TABLE natural_control_approvals (
    session_id TEXT PRIMARY KEY REFERENCES harness_sessions(session_id),
    user_ref TEXT NOT NULL,
    project_id TEXT,
    command TEXT NOT NULL,
    state_revision TEXT NOT NULL,
    approval_code TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','consumed','expired')),
    expires_at TEXT NOT NULL
);
