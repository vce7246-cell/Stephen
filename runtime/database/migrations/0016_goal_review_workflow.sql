CREATE TABLE goal_review_authorizations (
    goal_id TEXT PRIMARY KEY REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    grant_id TEXT NOT NULL UNIQUE REFERENCES automation_grants(grant_id),
    schedule_id TEXT NOT NULL UNIQUE REFERENCES schedules(schedule_id),
    status TEXT NOT NULL CHECK(status IN ('active','revoked')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE goal_review_approvals (
    approval_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    request_updated_at TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','consumed','cancelled'))
);
