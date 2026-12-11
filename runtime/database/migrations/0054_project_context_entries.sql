CREATE TABLE project_context_entries (
    entry_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    user_ref TEXT NOT NULL,
    field TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    verification TEXT NOT NULL CHECK(verification IN ('user_confirmed','unverified')),
    valid_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','superseded','withdrawn'))
);
CREATE INDEX project_context_scope_idx ON project_context_entries(user_ref, project_id, status);
