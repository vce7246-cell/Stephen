CREATE TABLE approval_requests (
    approval_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES harness_sessions(session_id),
    task_id TEXT NOT NULL REFERENCES harness_tasks(task_id),
    action_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL CHECK (json_valid(arguments_json) AND json_type(arguments_json) = 'object'),
    arguments_hash TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','expired')),
    execution_status TEXT NOT NULL CHECK (execution_status IN
        ('not_started','inflight','completed','unknown','denied')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    execution_started_at TEXT,
    execution_finished_at TEXT
);

CREATE INDEX approval_requests_pending_idx
    ON approval_requests(user_id,session_id,status,expires_at);
