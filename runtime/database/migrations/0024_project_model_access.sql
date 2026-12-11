CREATE TABLE project_model_access (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
    user_ref TEXT NOT NULL,
    model_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','active','disabled')),
    approval_code TEXT,
    requested_at TEXT NOT NULL,
    approved_at TEXT
);
