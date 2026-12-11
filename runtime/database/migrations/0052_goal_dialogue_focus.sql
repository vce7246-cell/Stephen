-- A short-lived navigation reference, never Goal state, memory or authority.
CREATE TABLE goal_dialogue_focus (
    session_id TEXT PRIMARY KEY REFERENCES harness_sessions(session_id),
    user_ref TEXT NOT NULL,
    project_id TEXT,
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    goal_revision INTEGER NOT NULL,
    state_revision TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
