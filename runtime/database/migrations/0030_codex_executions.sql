CREATE TABLE codex_executions (
    execution_id TEXT PRIMARY KEY,
    handoff_id TEXT NOT NULL UNIQUE REFERENCES agent_handoffs(handoff_id),
    user_ref TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    workspace TEXT NOT NULL,
    request_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','returned','failed','unknown')),
    exit_code INTEGER,
    report_path TEXT NOT NULL,
    report_sha256 TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(user_ref,request_id)
);
CREATE INDEX codex_executions_scope_idx ON codex_executions(user_ref,project_id,started_at);

