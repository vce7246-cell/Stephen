CREATE TABLE personal_goals (
    goal_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    title TEXT NOT NULL,
    success_criteria TEXT,
    deadline_note TEXT,
    review_rhythm TEXT,
    status TEXT NOT NULL CHECK(status IN ('draft','confirmed','paused','terminated')),
    confirmed_at TEXT,
    revision INTEGER NOT NULL,
    termination_requested_revision INTEGER,
    termination_requested_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX personal_goals_user_idx ON personal_goals(user_ref, updated_at);
