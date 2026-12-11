CREATE TABLE tui_sessions (
    session_id TEXT PRIMARY KEY REFERENCES harness_sessions(session_id)
);
