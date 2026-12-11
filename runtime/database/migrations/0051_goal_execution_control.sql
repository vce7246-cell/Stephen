-- Policies are snapshots of an explicitly confirmed review approval, never grants.
ALTER TABLE goal_review_approvals ADD COLUMN execution_policy_json TEXT;
ALTER TABLE event_inbox ADD COLUMN available_at TEXT;

CREATE TABLE goal_review_policies (
    grant_id TEXT PRIMARY KEY REFERENCES automation_grants(grant_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    settings_json TEXT NOT NULL
);
CREATE TABLE goal_review_leases (
    goal_id TEXT PRIMARY KEY REFERENCES personal_goals(goal_id),
    run_id TEXT NOT NULL UNIQUE REFERENCES workflow_runs(run_id),
    token TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE goal_review_meter (
    run_id TEXT PRIMARY KEY REFERENCES workflow_runs(run_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    started_at TEXT NOT NULL,
    local_day TEXT NOT NULL
);
CREATE TABLE goal_model_meter (
    call_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    local_day TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('reserved','known','unknown')),
    ceiling TEXT NOT NULL,
    currency TEXT NOT NULL,
    actual_cost TEXT,
    finished_at TEXT
);
CREATE INDEX goal_model_meter_goal_day ON goal_model_meter(goal_id,local_day);
CREATE TABLE goal_control_decisions (
    decision_id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    reason TEXT NOT NULL,
    retry_at TEXT,
    recorded_at TEXT NOT NULL
);
CREATE TABLE goal_review_event_links (
    event_id TEXT PRIMARY KEY REFERENCES event_inbox(event_id),
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    reason TEXT NOT NULL
);
CREATE TABLE goal_notice_slots (
    goal_id TEXT PRIMARY KEY REFERENCES personal_goals(goal_id),
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    next_at TEXT NOT NULL
);
CREATE TABLE goal_notice_queue (
    run_id TEXT PRIMARY KEY REFERENCES workflow_runs(run_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    available_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','merged','finished','cancelled'))
);
