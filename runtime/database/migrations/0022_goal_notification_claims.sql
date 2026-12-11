CREATE TABLE goal_notification_claims (
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    fingerprint TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE REFERENCES workflow_runs(run_id),
    status TEXT NOT NULL CHECK(status IN ('pending','delivered')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(goal_id, fingerprint)
);
CREATE INDEX goal_notification_claims_goal_idx ON goal_notification_claims(goal_id, status);
