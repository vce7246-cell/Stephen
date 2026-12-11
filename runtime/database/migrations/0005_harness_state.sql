CREATE TABLE harness_sessions (
    session_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE harness_tasks (
    task_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES harness_sessions(session_id),
    invocation_id TEXT UNIQUE,
    state TEXT NOT NULL CHECK (state IN
        ('ready','running','tool_inflight','waiting_input','completed','blocked')),
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json) AND json_type(payload_json) = 'object'),
    updated_at TEXT NOT NULL
);

CREATE INDEX harness_tasks_session_idx ON harness_tasks(session_id);

CREATE TABLE harness_trace_events (
    event_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES harness_tasks(task_id),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    event_type TEXT NOT NULL,
    at_utc TEXT NOT NULL,
    status TEXT,
    skill TEXT,
    tool_id TEXT,
    call_id TEXT,
    reason_code TEXT,
    UNIQUE (task_id, sequence)
);
