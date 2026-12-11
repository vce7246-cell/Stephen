CREATE TABLE goal_milestones (
    milestone_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    title TEXT NOT NULL,
    expected_evidence TEXT NOT NULL,
    due_note TEXT,
    status TEXT NOT NULL CHECK(status IN ('planned','in_progress','verified','blocked','skipped')),
    next_step TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX goal_milestones_goal_idx ON goal_milestones(user_ref,goal_id,created_at);

CREATE TABLE goal_progress_evidence (
    evidence_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    milestone_id TEXT REFERENCES goal_milestones(milestone_id),
    user_ref TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    evidence_type TEXT NOT NULL CHECK(evidence_type IN ('tool_verified','user_confirmation','pending_verification')),
    summary TEXT NOT NULL,
    source_ref TEXT,
    source_run_id TEXT UNIQUE REFERENCES workflow_runs(run_id),
    valid INTEGER NOT NULL CHECK(valid IN (0,1)),
    recorded_at TEXT NOT NULL
);
CREATE INDEX goal_progress_evidence_goal_idx ON goal_progress_evidence(user_ref,goal_id,recorded_at);

CREATE TABLE goal_completions (
    goal_id TEXT PRIMARY KEY REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    requested_at TEXT NOT NULL,
    confirmed_at TEXT
);
